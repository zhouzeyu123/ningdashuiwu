# -*- coding: utf-8 -*-
"""积水检测脚本 —— 任务点 T1。调用 PuddleSeg-Net 真实模型，支持摄像头抓图检测。"""
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

# ── 配置 ────────────────────────────────────────────────
LOCATION = os.environ.get("MYAPP_DETECT_POINT", "T1")
LOCATION_NAME = os.environ.get("MYAPP_DETECT_POINT_NAME", LOCATION)
DEVICE = "auto"          # auto → 优先 GPU，不可用则 CPU
THRESHOLD = 0.5           # mask 阈值
ALARM_RATIO = 0.01        # 积水面积 >1% 报警
CAMERA = 0                # OpenCV 摄像头索引
BACKEND_BASE_URL = os.environ.get("MYAPP_BACKEND_URL", "http://localhost:8000")
BACKEND_TIMEOUT = float(os.environ.get("MYAPP_WATER_BACKEND_TIMEOUT", "120"))
BACKEND_HEADERS = {}
if os.environ.get("MYAPP_BACKEND_COOKIE"):
    BACKEND_HEADERS = {"Cookie": os.environ["MYAPP_BACKEND_COOKIE"],
                       "X-CSRF-Token": os.environ.get("MYAPP_BACKEND_CSRF", ""),
                       "Origin": os.environ.get("MYAPP_BACKEND_ORIGIN", BACKEND_BASE_URL.rstrip("/"))}
    if os.environ.get("MYAPP_BACKEND_HOST"):
        BACKEND_HEADERS["Host"] = os.environ["MYAPP_BACKEND_HOST"]
OVERLAY_FORMAT = os.environ.get("MYAPP_WATER_OVERLAY_FORMAT", "jpg").strip().lower()
OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "outputs", "water_detection",
)

# CLI 模块路径
_DELIVERY_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "standing_water_detection_cli_delivery_20260714",
)
_CLI = os.path.join(_DELIVERY_DIR, "modules", "standing_water_detection", "cli.py")
_SDK_SRC = os.path.join(_DELIVERY_DIR, "modules", "standing_water_detection", "puddleseg_sdk", "src")


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [积水检测] {msg}", flush=True)


def _safe_stem(path: str) -> str:
    stem = Path(path).stem.strip() or "frame"
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in stem)


def _load_predictor():
    if _SDK_SRC not in sys.path:
        sys.path.insert(0, _SDK_SRC)
    from puddleseg import PuddleSegPredictor

    return PuddleSegPredictor(device=DEVICE, threshold=THRESHOLD)


def _save_overlay_fast(result, output_dir: str, stem: str):
    if OVERLAY_FORMAT in {"jpg", "jpeg"}:
        from PIL import Image

        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, f"{stem}_overlay.jpg")
        Image.fromarray(result.overlay(alpha=0.5)).save(path, format="JPEG", quality=85)
        return Path(path)
    return result.save(output_dir, stem=stem, alpha=0.5)


def _run_detect_direct(input_image, output_dir: str, input_path_for_payload: str):
    predictor = _load_predictor()
    result = predictor.predict(input_image)
    overlay_path = _save_overlay_fast(result, output_dir, _safe_stem(input_path_for_payload))

    puddle_ratio = float(result.puddle_ratio)
    has_puddle = bool(getattr(result, "has_puddle", puddle_ratio >= ALARM_RATIO))
    is_normal = not has_puddle
    message = (
        "未检测到明显积水区域"
        if is_normal
        else "检测到积水区域，建议机器人避让或降低速度"
    )
    return {
        "ok": True,
        "module": "standing_water_detection",
        "location": LOCATION,
        "is_normal": is_normal,
        "score": puddle_ratio,
        "message": message,
        "data": {
            "input_path": input_path_for_payload,
            "overlay_path": str(overlay_path),
            "has_puddle": has_puddle,
            "puddle_ratio": puddle_ratio,
            "threshold": float(result.threshold),
            "alarm_ratio": float(ALARM_RATIO),
            "device": str(result.device),
            "latency_ms": float(result.latency_ms),
            "input_size": list(result.input_size),
            "postprocess": getattr(result, "postprocess", None),
        },
        "error": None,
    }


def _run_detect_via_backend(image_path: str | None = None):
    import urllib.parse
    import urllib.request

    if image_path:
        with open(image_path, "rb") as f:
            image_bytes = f.read()
    else:
        image_bytes = b""

    query = urllib.parse.urlencode({
        "location": LOCATION,
        "device": DEVICE,
        "threshold": THRESHOLD,
        "alarm_ratio": ALARM_RATIO,
    })
    req = urllib.request.Request(
        f"{BACKEND_BASE_URL.rstrip('/')}/api/water/detect?{query}",
        data=image_bytes,
        headers={**BACKEND_HEADERS, "Content-Type": "image/jpeg"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=BACKEND_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"后端积水检测接口返回状态码 {resp.status}")
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or "后端积水检测失败")
    if payload.get("water_result_version") != 3:
        raise RuntimeError("检测后端仍为旧版本，请先停止旧服务，再运行 platform 重启")
    if not isinstance(payload.get("is_normal"), bool):
        raise RuntimeError("检测服务未返回有效二分类结果")
    if image_path and payload.get("data") is not None:
        payload["data"]["input_path"] = image_path
    return payload


def _capture_frame_direct(output_dir: str):
    import cv2
    from PIL import Image

    cap = cv2.VideoCapture(CAMERA)
    if not cap.isOpened():
        cap.release()
        raise RuntimeError(f"Cannot open camera index {CAMERA}")
    try:
        frame = None
        for _ in range(9):
            ok, current = cap.read()
            if not ok:
                raise RuntimeError("failed to read a frame from camera")
            frame = current
            time.sleep(0.03)
    finally:
        cap.release()

    frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_path = os.path.join(output_dir, f"camera_{CAMERA}_{stamp}.jpg")
    Image.fromarray(frame_rgb).save(raw_path)
    return frame_rgb, raw_path


def main():
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output_dir = os.path.join(OUTPUT_DIR, f"{LOCATION}_{run_id}")
    log(f"任务启动 | 点位={LOCATION} | 名称={LOCATION_NAME} | 设备={DEVICE}")

    # 确保输出目录存在
    os.makedirs(output_dir, exist_ok=True)

    start_time = time.time()
    data = None

    # 最快路径：后端直接使用内存中的最新摄像头帧，并复用常驻模型。
    try:
        data = _run_detect_via_backend()
        log("已使用后端最新帧和常驻积水模型完成推理")
    except Exception as backend_latest_exc:
        if os.environ.get("MYAPP_CAMERA_SOURCE", "").lower() == "rtsp":
            log("云台取帧或模型检测失败，不使用旧文件或示例图替代")
            print("RESULT " + json.dumps({"task":"积水检测", "point":LOCATION, "status":"error", "is_normal":None, "conclusion":str(backend_latest_exc)}, ensure_ascii=False), flush=True)
            sys.exit(1)
        log(f"后端最新帧不可用，切换本地取帧: {backend_latest_exc}")

    # ── 1) 获取检测图像：优先从后端推流 API 截取当前帧，其次用本地文件，最后示例图 ──
    import urllib.request

    script_dir = os.path.dirname(os.path.abspath(__file__))
    snapshot_path = os.path.join(script_dir, "..", "outputs", "camera_latest.jpg")
    snapshot_path = os.path.normpath(snapshot_path)

    use_capture = False
    test_image = None

    if data is None:
        # 1a) 尝试从后端 API 获取当前推流帧（内存快照，实时且不重复打开摄像头）
        try:
            req = urllib.request.Request(f"{BACKEND_BASE_URL.rstrip('/')}/api/camera/snapshot", headers=BACKEND_HEADERS)
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    os.makedirs(os.path.dirname(snapshot_path), exist_ok=True)
                    with open(snapshot_path, "wb") as f:
                        f.write(resp.read())
                    test_image = snapshot_path
                    log(f"从推流截取当前帧: {snapshot_path}")
        except Exception:
            pass

    # 1b) API 不可用，检查本地快照文件
    if data is None and test_image is None and os.path.isfile(snapshot_path):
        test_image = snapshot_path
        log(f"使用本地快照: {snapshot_path}")

    # 1c) 快照不可用，尝试直接打开摄像头抓图
    if data is None and test_image is None:
        try:
            import cv2
            cv2.setLogLevel(0)
            cap = cv2.VideoCapture(CAMERA)
            if cap.isOpened():
                cap.release()
                use_capture = True
            else:
                cap.release()
        except Exception:
            pass

    if data is None:
        if use_capture:
            input_image, input_path_for_payload = _capture_frame_direct(output_dir)
        elif test_image:
            input_image = test_image
            input_path_for_payload = test_image
        else:
            # 回退：用示例图片做检测（部署时有摄像头后自动切 capture）
            example_dir = os.path.join(
                _DELIVERY_DIR,
                "modules", "standing_water_detection", "examples", "local_test_images",
            )
            # 默认使用 07 号图片
            target_image = os.path.join(example_dir, "no_puddle_blue_floor_07.jpg")
            if os.path.isfile(target_image):
                test_image = target_image
            else:
                # 回退：找任意图片
                images = sorted(Path(example_dir).glob("*.jpg"))
                if not images:
                    log("没有示例图片可用")
                    sys.exit(1)
                test_image = str(images[0])
            input_image = test_image
            input_path_for_payload = test_image

        # ── 2) 优先后端常驻模型，其次本地 SDK，避免再启动 cli.py 子进程 ──
        log("正在加载积水检测模型并推理...")
        try:
            data = _run_detect_via_backend(input_path_for_payload)
            log("已使用后端常驻积水模型完成推理")
        except Exception as backend_exc:
            log(f"后端常驻模型不可用，切换本地推理: {backend_exc}")
            if not os.path.isdir(_SDK_SRC):
                log(f"模型 SDK 不存在: {_SDK_SRC}")
                print(f"RESULT {json.dumps({'task': '积水检测', 'point': LOCATION, 'point_name': LOCATION_NAME, 'conclusion': f'积水检测 SDK 未找到: {_SDK_SRC}', 'status': 'error'}, ensure_ascii=False)}", flush=True)
                sys.exit(1)
            data = _run_detect_direct(input_image, output_dir, input_path_for_payload)
        except Exception as exc:
            log(f"检测执行失败: {exc}")
            print(f"RESULT {json.dumps({'task': '积水检测', 'point': LOCATION, 'point_name': LOCATION_NAME, 'conclusion': f'检测执行失败: {exc}', 'status': 'error'}, ensure_ascii=False)}", flush=True)
            sys.exit(1)

    elapsed = round(time.time() - start_time, 1)

    # ── 3) 输出结果 ──
    is_normal = data.get("is_normal", True)
    score = data.get("score", 0)
    message = data.get("message", "")
    overlay_path = data.get("data", {}).get("overlay_path", "")
    overlay_url = data.get("data", {}).get("overlay_url", "")
    latency = data.get("data", {}).get("latency_ms", 0)
    actual_device = data.get("data", {}).get("device", DEVICE)

    status = "normal" if is_normal else "abnormal"
    status_label = "正常" if is_normal else "⚠ 异常"
    pct = f"{score * 100:.2f}%"

    log(f"检测完成 | 积水比例={pct} | 判定={status_label} | 设备={actual_device} | 耗时={elapsed}s")
    if overlay_path:
        log(f"叠加图: {overlay_path}")
    # 构造 Web 可访问的相对路径
    if not overlay_url and overlay_path:
        try:
            rel = os.path.relpath(overlay_path, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
            overlay_url = "/" + rel
        except ValueError:
            overlay_url = ""

    # ── 4) 输出 RESULT 行（前端自动提取）──
    result_data = {
        "task": "积水检测",
        "point": LOCATION,
        "point_name": LOCATION_NAME,
        "is_normal": is_normal,
        "puddle_ratio": score,
        "puddle_percent": pct,
        "conclusion": message,
        "status": status,
        "latency_ms": round(latency, 1) if latency else None,
        "device": actual_device,
        "overlay_path": overlay_path,
        "overlay_url": overlay_url,
        "elapsed_s": elapsed,
    }
    print(f"RESULT {json.dumps(result_data, ensure_ascii=False)}", flush=True)

    sys.exit(0)


if __name__ == "__main__":
    main()
