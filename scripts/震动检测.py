# -*- coding: utf-8 -*-
"""振动传感器尚未接入，明确返回未实现。"""
from _detection_base import log


def main():
    log("震动检测", "真实振动传感器尚未接入；未采样，未生成检测结果。")
    raise SystemExit(2)


if __name__ == "__main__":
    main()
