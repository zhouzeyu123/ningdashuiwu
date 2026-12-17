#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每秒打印系统时间，持续2分钟（120秒）"""

import time
from datetime import datetime

DURATION = 120

print(f"开始打印系统时间，将持续 {DURATION} 秒...")
print("=" * 44)

for i in range(1, DURATION + 1):
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{i:3d}/{DURATION}] {current_time}")
    time.sleep(1)

print("=" * 44)
print(f"完成！已运行 {DURATION} 秒。")
