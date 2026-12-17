# -*- coding: utf-8 -*-
"""旧机械臂展示入口。真实按压任务使用 press_button 工程的独立驱动。"""
from _detection_base import log


def main():
    log("机械臂操作", "此旧入口尚未接入真实机械臂反馈；未执行动作，未生成成功结果。")
    raise SystemExit(2)


if __name__ == "__main__":
    main()
