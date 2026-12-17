"""Local account administration. Passwords are read without echoing or CLI arguments."""

import argparse
import getpass
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from access_control import Settings, Store, load_public_environment


def main():
    load_public_environment(ROOT)
    parser = argparse.ArgumentParser(description="巡检系统账号管理（在系统主机上运行）")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-user", help="创建账号")
    create.add_argument("username")
    create.add_argument("--role", choices=["viewer", "operator", "admin"], default="viewer")
    create.add_argument("--devices", default=os.environ.get("MYAPP_DEVICE_ID", "robot-1"))
    reset = sub.add_parser("reset-password", help="重置密码并撤销已有登录")
    reset.add_argument("username")
    disable = sub.add_parser("disable-user", help="停用账号并撤销已有登录")
    disable.add_argument("username")
    sub.add_parser("list-users", help="列出账号")
    publish = sub.add_parser("publish-file", help="将 outputs 中的文件发布给指定设备的授权用户")
    publish.add_argument("path")
    publish.add_argument("--device", default=os.environ.get("MYAPP_DEVICE_ID", "robot-1"))
    publish.add_argument("--task", default="")
    args = parser.parse_args()
    # Local account management does not need a public hostname.
    settings = Settings(Path(os.environ.get("MYAPP_ACCESS_DB", str(ROOT / "logs/access.sqlite3"))), ROOT / "outputs")
    store = Store(settings)
    try:
        if args.command in {"create-user", "reset-password"}:
            password = getpass.getpass("输入密码（12～128 位，不显示）：")
            if password != getpass.getpass("再次输入密码："):
                raise ValueError("两次密码不一致")
            if args.command == "create-user":
                store.create_user(args.username, password, args.role, args.devices.split(","))
            else:
                store.reset_password(args.username, password)
            store.audit("local-admin", args.command, args.username)
        elif args.command == "disable-user":
            user = store.user(args.username)
            if not user:
                raise ValueError("账号不存在")
            store.update_user(args.username, enabled=False, role=user["role"], devices=user["devices"])
            store.audit("local-admin", args.command, args.username)
        elif args.command == "list-users":
            with store.db() as db:
                names = [r[0] for r in db.execute("SELECT username FROM users ORDER BY username")]
            print(json.dumps([store.user(name) for name in names], ensure_ascii=False, indent=2))
        elif args.command == "publish-file":
            identifier = store.register_file(Path(args.path), args.device, args.task)
            store.audit("local-admin", args.command, identifier)
            print("文件地址：/api/files/" + identifier)
        print("已完成。")
        return 0
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
