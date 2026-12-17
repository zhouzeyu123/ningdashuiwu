"""Read-only X30 map check from a local interactive Windows terminal."""
import json
import math
from pathlib import Path
import runpy
import os
import re
import subprocess
import sys

REMOTE = r'''
cd "$HOME/jy_cog/system" || exit 1
echo '=== Packages ==='
dpkg-query -W slam localization nav robot-server broker 2>/dev/null
echo '=== Selected map ==='
ls -ld map maps/110-20261214-160518
readlink -f map
for d in map maps/110-20261214-160518; do
    for f in "$d"/*.yaml; do
        [ -f "$f" ] && grep -E '^(image|resolution|origin):' "$f"
    done
    sha256sum "$d"/*.pgm "$d"/*.yaml "$d"/*.pcd 2>/dev/null
done
for config in conf/robot_server/map.toml conf/broker/map.toml; do
    if [ -f "$config" ]; then echo "$config"; grep -E '^[[:space:]]*(path|id|name|map_path)[[:space:]]*=' "$config" | head -n 18; fi
done
echo '=== Navigation ==='
ls scripts/ | grep -Ei 'nav|rviz|map|loc'
systemctl list-units --type=service --no-pager --no-legend --plain | grep -Ei 'robot[_-]?server|navigat|localization|slam|mapping|nav[.]service|broker[.]service'
ls /opt/ros/ 2>/dev/null
if command -v rostopic >/dev/null; then
    timeout 5 rostopic echo -n 1 /map/info 2>/dev/null
    timeout 4 rostopic echo -n 1 /location_status 2>/dev/null
fi
echo '=== Map utility ==='
command -v drmap
if command -v drmap >/dev/null; then timeout 5s drmap --help </dev/null 2>&1 | head -n 80; fi
echo '=== Check complete ==='
'''


RUNTIME = r'''
cd "$HOME/jy_cog/system" || exit 1
echo '=== Local commands ==='
file -L /usr/local/bin/drmap
if grep -Iq . /usr/local/bin/drmap; then
    grep -E 'case |(nav|loc|mapping|usage|apply|status|restart|reload|help)([ )_]|$)' /usr/local/bin/drmap | head -n 55
fi
echo '=== Navigation scripts ==='
for f in start_nav.sh nav.sh nav_exe.sh start_rviz.sh; do
    echo "$f"
    if grep -Iq . scripts/"$f"; then head -n 90 scripts/"$f"; fi
done
echo '=== Running navigation processes ==='
ps -eo comm,etimes | grep -Ei 'ros(master|launch|core)|locali|slam|nav|robot.server|broker|move_base|rviz|mapping|map_server|lidar'
systemctl list-units --all --type=service --no-pager --no-legend --plain | grep -Ei 'robot|nav|cog|slam|lok|localiz|mapping|broker' | head -n 50
echo '=== Active ROS mapping ==='
if [ -r /opt/ros/noetic/setup.sh ]; then
    . /opt/ros/noetic/setup.sh
    timeout 5 rosnode list 2>&1 | grep -Ei 'locali|slam|nav|robot.server|broker|map|move_base|rviz|error|lidar|laser|planner|vmap'
    timeout 4 rostopic list 2>&1 | grep -E 'map|locali|location|relo[c]|initialpose|error|/odom$|/.*status$|/scan$|/livox/lidar' | head -n 40
    timeout 5 rostopic echo -n 1 /map/info 2>&1 | head -n 18
    timeout 4 rostopic echo -n 1 /location_status 2>&1 | head -n 4
    timeout 4 rostopic echo -n 1 /globalmap/header 2>&1 | head -n 8
fi
echo '=== Check complete ==='
'''

DETAIL = r'''
cd "$HOME/jy_cog/system" || exit 1
echo '=== Map manager ==='
readlink -f /usr/local/bin/drmap
head -n 100 /usr/local/bin/drmap
echo '=== Map application helper ==='
for f in "$(dirname "$(readlink -f /usr/local/bin/drmap)")"/drmap_apply scripts/drmap/drmap_apply scripts/drmap_apply $(find /opt/robot /usr/local/bin/ -name drmap_apply 2>/dev/null | head -n 3); do
    if [ -f "$f" ]; then
        file -L "$f"
        if grep -Iq . "$f"; then head -n 280 "$f"; fi
        break
    fi
done
echo '=== Map settings ==='
grep -vE '^[[:space:]]*($|#)' conf/robot_server/map.toml | head -n 35
ls -l ./map/ | head -n 12
echo '=== ROS read-only diagnostics ==='
. /opt/ros/noetic/setup.sh
timeout 4 rosservice list | grep -Ei 'update.*map|map.*(load|update|change|switch|apply)|switch.*map|localization|reloc' | head -n 30
timeout 4 rostopic info /map_update_task | head -n 14
timeout 4 rostopic info /localization/reloc | head -n 14
timeout 4 rostopic echo -n 1 /map/info | head -n 17
timeout 4 rostopic echo -n 1 /move_base/status | head -n 14
timeout 4 rostopic echo -n 1 /location_status | head -n 2
timeout 4 rostopic echo -n 1 /localization_status/detail | head -c 1100
echo
timeout 4 rostopic echo -n 1 /localization_status/matching_error | head -c 500
echo
timeout 4 rostopic echo -n 1 /livox/lidar/header | head -n 6
echo '=== Check complete ==='
'''

SERVER = r'''
cd "$HOME/jy_cog/system" || exit 1
echo "=== Map configuration ==="
cat conf/robot_server/map.toml | head -n 70
ls -l map/ | head -n 14
echo "=== Server launcher ==="
find -L /opt/robot/share/robot_server/scripts /opt/robot/share/system/scripts -maxdepth 2 -type f -iname '*server*.sh' -print 2>/dev/null
for f in /opt/robot/share/robot_server/scripts/robot_server.sh scripts/start_robot_server.sh; do
    if [ -r "$f" ]; then grep -E 'robot_server|systemctl|roslaunch|source ' "$f" | head -n 25; fi
done
echo "=== ROS grid and costmap ==="
. /opt/ros/noetic/setup.sh
timeout 5 rosnode info /robot_server 2>/dev/null | grep -E 'map|pid|Pid|location|localization|nav|status|ERROR' | head -n 30
timeout 6 rostopic echo -n 1 /map/info | head -n 18
timeout 6 rostopic echo -n 1 /move_base/global_costmap/costmap/info | head -n 18
timeout 4 rostopic echo -n 1 /location_status | head -n 2
timeout 4 rostopic echo -n 1 /move_base/status | head -n 12
timeout 4 rosservice list | grep -Ei '(switch|reload|load|update).*map|map.*(switch|reload|load|update)'
timeout 4 rosparam list | grep -Ei 'grid.*(map|id)|map.*(path|id|file)' | head -n 20
echo "=== RobotServer owner ==="
ps -eo pid,ppid,user,comm | grep -Ei 'server|broker|daemon|nav|monitor' | head -n 40
echo '=== Check complete ==='
'''

ROOT = Path(__file__).resolve().parents[1]


def compare_live(floor, items, valid):
    x, y = floor["origin"][:2]
    res = floor["resolution"]
    expected = {"Res": res, "X0": x, "Y0": y, "H": floor["height"]}
    mismatch = [k for k, v in expected.items()
                if k not in items or not math.isclose(float(items[k]), v, rel_tol=0, abs_tol=0.00001)]
    if mismatch:
        return False, "地图参数不一致或缺失 " + ", ".join(mismatch)
    if not valid:
        return False, "地图参数相符，定位尚未恢复"
    px, py = float(items["PosX"]), float(items["PosY"])
    if not (x <= px < x + res * floor["width"] and y <= py < y + res * floor["height"]):
        return False, "上报位置在新图范围外"
    return True, "地图参数相符，定位状态正常。还需核对地图内容和现场朝向。"


def live():
    config = json.loads((ROOT / "outputs/map/floors.json").read_text("utf-8"))
    floor = next(f for f in config["floors"] if f["floorId"] == config["defaultFloorId"])
    status = runpy.run_path(str(ROOT / "scripts/查询本体状态脚本.py"))
    items = status["parse_items"](status["send_status_request"]("192.168.1.106", 30000, timeout=4))
    fields = "X0 Y0 H Res Location PosX PosY PosZ Yaw MotionState Speed ChargeState Electricity"
    print(floor["floorId"], " ".join(f"{k}={items.get(k, '?')}" for k in fields.split()))
    ok, message = compare_live(floor, items, status["has_valid_pose"](items))
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    if "--live" in sys.argv:
        try:
            sys.exit(live())
        except (OSError, ValueError, KeyError, StopIteration) as error:
            sys.exit(f"没有取得完整的地图与定位状态。{error}")
    checks = {"--details": ("details", DETAIL), "--runtime": ("runtime", RUNTIME), "--server": ("server", SERVER)}
    user = os.getenv("X30_SSH_USER", "").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user):
        sys.exit("请先通过 X30_SSH_USER 设置设备的 SSH 登录用户名。")
    mode, command = checks.get(sys.argv[-1], ("check", REMOTE))
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW(f"X30 地图检查 · {mode} · 192.168.1.106")
    path = ROOT / "logs" / f"x30-map-{mode}.txt"
    path.parent.mkdir(exist_ok=True)
    print("只读核对 X30 地图，请在下方输入设备的 SSH 密码。输入时不显示字符。", flush=True)
    check = subprocess.run(
        ["ssh.exe", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=6",
         user + "@192.168.1.106", command],
        stdout=subprocess.PIPE,
    )
    complete = check.returncode == 0 and b"=== Check complete ===" in check.stdout
    if complete:
        path.write_bytes(check.stdout)
        print(check.stdout.decode("utf-8", errors="replace"))
        print("检查结果已保存", path)
    else:
        if check.stdout:
            partial = path.with_suffix(".partial.txt")
            partial.write_bytes(check.stdout)
            print("部分检查结果已保存到", partial)
        print(f"SSH 检查未完成，退出码 {check.returncode}。未更改机器狗。")
        input("按回车关闭窗口。")
        sys.exit(1)
