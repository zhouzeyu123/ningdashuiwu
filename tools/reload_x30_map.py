"""Interactive Windows helper for the on-site X30. Never sends movement commands."""
from pathlib import Path
import hashlib
import os
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import x30_nav_client as nav
from robot_link import parse_grid

HOST = "192.168.1.106"
MAP = "110-20261214-160518"
SERVER_MODE = "--server" in sys.argv
LOG = ROOT / "logs" / ("x30-server-reload.txt" if SERVER_MODE else "x30-reload-check.txt")

# Only operate on the already selected package. No map replacement, chmod or reboot.
PROBE = r"""
cd "$HOME/jy_cog/system" || exit 1
echo "LOGIN=$(id -un)"
echo "MAP=$(readlink -f map)"
echo "ACTIVE=$(readlink -f maps/active)"
ls -ld map maps/active 2>/dev/null
jy_home=$(dirname "$(readlink -f scripts/start_nav.sh)")/../..
loc="$jy_home/localization/scripts"
if [ map -ef maps/110-20261214-160518 ] && [ maps/active -ef map ] && [ -r "$loc/localization.sh" ] && [ -r "$loc/localization_stop.sh" ]; then echo TARGET_OK; fi
sha256sum map/jueying.pgm map/jueying.yaml map/jueying.pcd
ps -eo user,pid,ppid,comm | grep -E 'map_server|localization_ro|move_base|rviz|rosmaster|roslaunch|supervisord|roscore'
for n in map_server localization_ro move_base; do
  for i in $(pgrep -x "$n"); do
    echo "OWNER=$(ps -o user= -p "$i" | tr -d ' ')"
    head -n 2 /proc/"$i"/cgroup
  done
done
for n in localization htx_nav planner; do echo "UNIT=$n:$(systemctl is-active "$n" 2>/dev/null)"; done
echo "STOP_SCRIPT"
head -n 90 "$loc/localization_stop.sh"
echo "START_SCRIPT"
head -n 90 "$loc/localization.sh"
cat "$jy_home/system/conf/lidar_type"
echo
echo "END_STOP_SCRIPT"
if [ -r /opt/ros/noetic/setup.sh ]; then
  . /opt/ros/noetic/setup.sh
  timeout 4 rostopic echo -n 1 /move_base/status 2>/dev/null | head -n 24
  timeout 4 rostopic echo -n 1 /map/info 2>/dev/null | head -n 18
fi
echo 'PROBE_DONE'
"""

RELOAD = r"""
cd "$HOME/jy_cog/system" || exit 1
[ map -ef maps/110-20261214-160518 ] && [ maps/active -ef map ] || exit 2
timeout 4 rostopic echo -n 1 /move_base/status </dev/null | grep -Fq 'status_list: []' || exit 3
lidar_type=$(cat "$jy_home/system/conf/lidar_type")
if [ -z "$lidar_type" ]; then lidar_type=livox; fi
cd "$loc" || exit 4
log=$(mktemp /tmp/x30-nav-log.XXXXXXXX) || exit 5
echo "NAV_LOG=$log"
timeout 15 bash localization_stop.sh </dev/null >>"$log" 2>&1
sleep 5
if pgrep -x map_server >/dev/null || pgrep -x localization_ro >/dev/null; then
  echo 'An existing map or localization process was detected. No duplicate launch.'
else
  nohup bash localization.sh false "$lidar_type" </dev/null >>"$log" 2>&1 &
fi
sleep 14
ps -eo user,pid,comm | grep -E 'map_server|localization_ro|move_base'
tail -n 12 "$log"
timeout 6 rostopic echo -n 1 /map/info 2>/dev/null | head -n 18
timeout 4 rostopic echo -n 1 /location_status 2>/dev/null | head -n 4
echo READY
"""

SERVER_CHECK = r"""
srv=/opt/robot/share/robot_server/scripts
echo "SERVER_SCRIPT"
head -n 100 "$srv/robot_server.sh"
head -n 60 "$srv/robot_server_stop.sh"
server_pid=$(pgrep -x RobotServer)
if [ -r "$srv/robot_server.sh" ] && [ -r "$srv/robot_server_stop.sh" ] &&
   [ "$(ps -o user= -p "$server_pid" | tr -d ' ')" = "$(id -un)" ] &&
   [ "$(ps -o ppid= -p "$server_pid" | tr -d ' ')" = 1 ] &&
   [ "$server_pid" = "$(pgrep -xu "$(id -un)" RobotServer)" ]; then echo SERVER_OK; fi
timeout 6 rostopic echo -n 1 /move_base/global_costmap/costmap/info </dev/null | head -n 18
echo PROBE_DONE
"""

SERVER_REFRESH = r"""
cd "$HOME/jy_cog/system" || exit 1
[ map -ef maps/110-20261214-160518 ] && [ maps/active -ef map ] || exit 2
[ "$server_pid" = "$(pgrep -x RobotServer)" ] || exit 3
timeout 4 rostopic echo -n 1 /move_base/status </dev/null | grep -Fq 'status_list: []' || exit 4
cd "$srv" || exit 5
log=$(mktemp /tmp/x30-server-log.XXXXXXXX) || exit 6
echo "SERVER_LOG=$log"
nohup bash robot_server.sh </dev/null >"$log" 2>&1 &
sleep 10
ps -eo user,pid,comm | grep -E 'RobotServer|map_server|localization_ro|move_base'
tail -n 16 "$log"
echo READY
"""

def idle():
    if not nav.query_nav_task(HOST, 30000, 4)["idle"]:
        raise RuntimeError("当前任务不是空闲状态")
    for _ in range(2):
        s = nav.query_robot_status(HOST, 30000, 4)["items"]
        if (any(s.get(k) != "0" for k in ("MotionState", "OnDockState", "MotorState", "ChargeState"))
                or not abs(float(s["Speed"])) < 0.03):
            raise RuntimeError("机器狗未静止趴下或仍在充电，暂不重载")
        time.sleep(.35)
    return parse_grid(s)

def selected(grid):
    return grid and grid["height"] == 493 and all(abs(x-y) < 1e-5 for x,y in
        zip([grid["resolution"], *grid["origin"]], [0.1, -52.7, -4.1]))

def send(proc, cmd):
    proc.stdin.write((cmd + "\n").encode("utf-8"))
    proc.stdin.flush()

def main():
    user = os.getenv("X30_SSH_USER", "").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user):
        sys.exit("请先通过 X30_SSH_USER 设置设备的 SSH 登录用户名。")
    if selected(idle()):
        print("当前已上报 110 的地图参数，不重复重启。")
        return
    print("请在 SSH 提示下输入设备登录密码。程序先检查地图和正在运行的服务，不会下发运动。",flush=True)
    proc = subprocess.Popen(["ssh.exe", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=7",
        user + "@" + HOST, "bash -s"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        send(proc, PROBE.replace("echo 'PROBE_DONE'", SERVER_CHECK) if SERVER_MODE else PROBE)
        lines = []
        for line in iter(proc.stdout.readline, b""):
            lines.append(line.decode("utf-8", "replace").strip())
            if lines[-1] == "PROBE_DONE":
                break
        LOG.write_text("\n".join(lines), encoding="utf-8")
        if "PROBE_DONE" not in lines:
            raise RuntimeError("SSH 检查未完成，请查看上方消息")
        if "TARGET_OK" not in lines:
            raise RuntimeError("机器狗当前地图链接或安装路径不匹配")
        for name in ("jueying.pgm", "jueying.yaml", "jueying.pcd"):
            expected = hashlib.sha256((ROOT / "map_sources" / MAP / name).read_bytes()).hexdigest()
            if f"{expected}  map/{name}" not in lines:
                raise RuntimeError("地图校验未通过 " + name)
        print("110 栅格、点云及配置均匹配。已记录启动方式。")
        owners = {x[6:] for x in lines if x.startswith("OWNER=")}
        if owners != {user} or any(x.startswith("UNIT=") and not x.endswith(":inactive") for x in lines):
            print("当前导航由其他用户或系统服务管理，未强制停止。",owners)
            return
        if "status_list: []" not in lines:
            print("没有获得空闲导航队列确认，保留现状。")
            return
        if SERVER_MODE:
            if "SERVER_OK" not in lines or any(lines.count(field) != 2 for field in
                                                  ("height: 493", "width: 589", "x: -52.7", "y: -4.1")):
                raise RuntimeError("地图与全局规划参数或 RobotServer 进程来源未能确认")
            print("地图和全局规划器已匹配。将重启 RobotServer 通信服务，控制连接会临时断开。不会发起行走。")
        else:
            print("将通过厂商脚本重载定位和地图，期间定位将中断。不会启动新的 RViz 或导航任务。")
        if input("现场已清空，机器狗已停稳，没有巡检或建图任务，确认重载请按 Y 再回车，其余键取消：").strip().lower() != "y":
            return
        if selected(idle()):
            return
        print("正在重载，请勿关闭，约需 30 秒。", flush=True)
        send(proc, SERVER_REFRESH if SERVER_MODE else RELOAD)
        result = ""
        for line in iter(proc.stdout.readline, b""):
            result += line.decode("utf-8", "replace")
            if line.strip() == b"READY":
                break
        with LOG.open("a", encoding="utf-8") as f:
            f.write("\n" + result)
        if not selected(parse_grid(nav.query_robot_status(HOST,30000,4)["items"])):
            raise RuntimeError("尚未确认新地图加载，先不要导航")
        print("已检测到新地图参数，还需核对定位和现场朝向。")
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.wait(timeout=12)

if __name__ == "__main__":
    if sys.platform == 'win32':
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW("X30 导航通信同步" if SERVER_MODE else "X30 现场地图检查")
    try:
        main()
    except Exception as e:
        print("检查结束。",e)
    input("按回车关闭。")

