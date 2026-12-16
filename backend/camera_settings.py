"""所有启动入口共用本机云台配置；环境变量可覆盖，凭据不返回前端。"""
import json
import os

def configure(root):
    path = root / "camera.local.json"
    if path.is_file():
        values = json.loads(path.read_text(encoding="utf-8-sig"))
        for key, value in values.items():
            if key.startswith("MYAPP_CAMERA_") or key == "MYAPP_THERMAL_CHANNEL":
                os.environ.setdefault(key, str(value))
