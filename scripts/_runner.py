#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
脚本执行包装器：实时把脚本 stdout 镜像到 logs/live_output.log，
后端会 tail 这个文件实现实时逐行输出。

用法：python3 scripts/_runner.py 脚本名.py [参数...]
"""
import sys
import os
import io
import runpy

# 日志镜像文件路径
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(SCRIPT_DIR, "..", "logs", "live_output.log")
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)


class TeeStdout:
    """同时写原 stdout 和日志文件的 stdout 替换。"""
    def __init__(self, log_path):
        self._stdout = sys.__stdout__
        self._f = open(log_path, "w", encoding="utf-8", buffering=1)  # 行缓冲
    def write(self, text):
        self._stdout.write(text)
        self._f.write(text)
        self._stdout.flush()
        self._f.flush()
    def flush(self):
        self._stdout.flush()
        self._f.flush()
    def isatty(self):
        return False


def main():
    if len(sys.argv) < 2:
        print("用法: python3 scripts/_runner.py <脚本名.py> [参数...]")
        sys.exit(1)

    target = sys.argv[1]
    target_path = os.path.join(SCRIPT_DIR, target)

    if not os.path.exists(target_path):
        print(f"脚本不存在: {target_path}")
        sys.exit(1)

    # 替换 stdout，所有 print 输出同时写日志文件
    sys.stdout = TeeStdout(LOG_PATH)

    # 把 sys.argv 设置成目标脚本的参数，让 argparse 正常工作
    sys.argv = [target_path] + sys.argv[2:]

    # 执行目标脚本
    try:
        runpy.run_path(target_path, run_name="__main__")
    except SystemExit as e:
        sys.stdout.flush()
        raise


if __name__ == "__main__":
    main()
