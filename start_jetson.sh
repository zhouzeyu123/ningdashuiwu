#!/usr/bin/env bash
set -euo pipefail

script_path="${BASH_SOURCE[0]}"
if [[ "$script_path" == */* ]]; then
    script_dir="${script_path%/*}"
    cd -- "${script_dir:-/}"
fi
ROOT="$PWD"
umask 077

usage() {
    printf '%s\n'         'bash start_jetson.sh               启动巡检平台'         'bash start_jetson.sh --check       检查 Python、视频依赖和模型文件'         'bash start_jetson.sh --check-water 用测试图片跑一次积水模型'
}

fail() {
    printf '启动未完成：%s\n' "$*" >&2
    exit 1
}

mode=${1:-start}
[[ $# -le 1 ]] || { usage >&2; exit 2; }
case "$mode" in
    -h|--help) usage; exit 0 ;;
    start|--check|--check-water) ;;
    *) usage >&2; exit 2 ;;
esac

PYTHON="$ROOT/.venv/bin/python"
[[ -x "$PYTHON" ]] || fail '请先按《Jetson 部署说明》创建 .venv 并安装依赖。'
[[ -f backend/main.py ]] || fail '找不到 backend/main.py，请从完整的解压目录启动。'
if [[ -f jetson.env ]]; then
    set -a
    source ./jetson.env
    set +a
fi
if [[ -x "$HOME/.local/opt/myapp-node22/bin/node" ]]; then
    export PATH="$HOME/.local/opt/myapp-node22/bin:$PATH"
fi
export PATH="$ROOT/.venv/bin:$PATH"
export PYTHONUTF8=1 PYTHONUNBUFFERED=1
export MYAPP_LOCAL_AUTH=1 MYAPP_PUBLIC_MODE=0
export MYAPP_BACKEND_URL='http://127.0.0.1:8001'
export MYAPP_WATER_DEVICE="${MYAPP_WATER_DEVICE:-cpu}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}" MKL_NUM_THREADS="${MKL_NUM_THREADS:-2}"

# Use the same account database for the server and manage_access.py.
export MYAPP_ACCESS_DB="${MYAPP_ACCESS_DB:-$ROOT/logs/access.sqlite3}"
mkdir -p -- logs outputs

if [[ "$mode" == --check || "$mode" == --check-water ]]; then
    if command -v node >/dev/null; then
        printf 'Node.js %s（喊话器需要 Node.js 18 或更高）\n' "$(node --version)"
    else
        printf '%s\n' '未找到 Node.js，使用喊话器前请按部署说明安装。'
    fi
    "$PYTHON" - "$mode" <<'PY'
import platform
import re
import sys
from pathlib import Path

sdk = Path("standing_water_detection_cli_delivery_20260714/modules/standing_water_detection/puddleseg_sdk/src")
weights = sdk / "puddleseg/weights/puddleseg_100ep_best.pth"
if not weights.is_file():
    raise SystemExit(f"找不到积水模型文件：{weights}")
if sys.version_info < (3, 10):
    raise SystemExit("需要 Python 3.10 或更新版本。")
print(f"Python {platform.python_version()} / {platform.machine()}")
try:
    import cv2
    import fastapi
    import minimalmodbus
    import numpy
    import reportlab
    import requests
    import serial
    import torch
    import uvicorn
    import websockets
    from PIL import Image
except ImportError as exc:
    raise SystemExit(f"依赖导入失败：{exc}。请检查《Jetson 部署说明》的安装步骤。") from exc

if not re.search(r"FFMPEG:\s+YES\b", cv2.getBuildInformation()):
    raise SystemExit("当前 OpenCV 没有 FFmpeg 支持，RTSP 视频需要部署说明指定的 OpenCV。")
print(f"OpenCV {cv2.__version__} / FFmpeg 可用")
print(f"PyTorch {torch.__version__} / CUDA 可用：{torch.cuda.is_available()}")

if sys.argv[1] == "--check-water":
    import os

    sys.path.insert(0, str(sdk.resolve()))
    from puddleseg import PuddleSegPredictor

    predictor = PuddleSegPredictor(device=os.environ["MYAPP_WATER_DEVICE"])
    result = predictor.predict(Image.new("RGB", (320, 240), (110, 115, 120)))
    if result.mask.shape != (240, 320):
        raise SystemExit(f"积水模型输出尺寸有误：{result.mask.shape}")
    print(f"积水模型推理通过（{result.device}，{result.latency_ms:.0f} ms，测试图片）")
PY
    exit 0
fi

if ss -H -ltn 'sport = :8001' | grep -q '[[:graph:]]'; then
    fail '8001 端口已被占用。请关闭旧的巡检平台，再运行本脚本。'
fi
printf '%s\n' '正在启动巡检平台。出现 Application startup complete 后，打开 http://127.0.0.1:8001 。'
printf '%s\n' '关闭平台请按 Ctrl+C。'
exec "$PYTHON" -u backend/main.py
