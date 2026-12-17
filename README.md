# 宁大水务 · X30 巡检系统

Windows 联调和 Jetson 部署共用一套巡检程序。操作员可以在地图上保存点位、编排多条路线、查看机器狗上报的位置和任务进度。

当前版本 `20261216-2` 包含多点导航衔接、原厂停障反馈处理和无线连接检查。上一个归档版本 [20261214-9](https://github.com/zhouzeyu123/ningdashuiwu/tree/20261214-9) 保留在 Git 历史中。

## 地图与路线

| 地图 | 点位数 | 路线数 | 数据 |
| --- | ---: | ---: | --- |
| 110 | 12 | 3 | [平面图](outputs/map/110-20261214-160518.png) · [原始栅格、点云与建图记录](map_sources/110-20261214-160518/) |
| F1 | 2 | 0 | [一层平面图](outputs/map/F1.png) |
| F2 | 0 | 0 | [二层平面图](outputs/map/F2.png) |

110 图的三条路线按本次导出时的页面序号显示。

| 路线 | 步数 | 执行顺序 |
| --- | ---: | --- |
| test | 2 | P1 → P2 |
| test-现场调整版 | 2 | P9 → P10 |
| 110路线 | 8 | P1 → P2 → P6 → P3 → P8 → P12 → P5 → P1 |

[地图配置](outputs/map/floors.json) 记录地图标识、分辨率和原点。服务从 [SQLite 数据库](logs/map_waypoints.sqlite3) 读取点位和路线。[JSON 快照](data/routes.json) 中的 `waypoint_ids` 依次引用点位的数据库 ID。通过界面编辑路线后，JSON 快照不会自动更新。旧版数据另见 [历史副本](history/20261214-9/)。

## Windows 联调

在仓库根目录打开 PowerShell。首次运行需安装 Python 3.10 并创建虚拟环境。

```powershell
py -3.10 -m venv .venv-win
.\.venv-win\Scripts\python.exe -m pip install -r requirements-jetson.txt
.\start_windows.ps1
```

打开 [本机巡检界面](http://127.0.0.1:8000/)。Windows 启动脚本关闭本机登录验证，请勿将该端口转发到公网。页面切换地图只选择本地视图，执行任务前还需核对真机加载的地图和定位。

- 无线联调时先在 Windows 连接机器狗热点，再在同一终端设置 `$env:X30_WIFI_SSIDS` 为实际热点名称，多个名称用英文逗号分隔。运行 `.\检查X30无线.cmd` 可只读检查连接和反馈。有线联调可运行 `.\检查X30网线.cmd`。
- 通过 SSH 检查地图前，设置 `$env:X30_SSH_USER` 为设备登录名并核对主机密钥。工具默认使用远端用户主目录下的 `jy_cog/system`。重载工具会中断定位，执行前需确认停稳且没有任务。
- 设备和语音识别配置可参考 [相机配置模板](camera.local.json.example) 和 [语音配置模板](.env.example)。请将本地配置和凭据留在设备上。

## 导航行为

路线图的连线表示点位顺序，实际行走路径由机器狗规划。程序确认当前点到达并等待停稳后，才会下发下一点。原厂报告停障且反馈正常时，程序等待原任务继续，障碍解除后机器狗可能自行恢复运动。反馈中断、等待超时或取消任务时，请在现场确认机器狗状态。Windows 版地图导航最低电量为 10%，Jetson 版为 20%。

请在受控场地由现场人员监护，先核对定位、行走区域和急停手段。历史点位不能代表现场当前可通行。

## Jetson 与可选模块

Jetson 使用 `.venv` 和 [jetson.env.example](jetson.env.example)，启动脚本为 `bash start_jetson.sh`。完整环境检查 `bash start_jetson.sh --check` 需要另行安装的 PyTorch、积水检测 SDK 和模型权重。喊话器依赖 Node.js 18 或更高版本。仓库未包含模型包、机械臂运行环境、机器人固件、现场私有配置或运行日志。

## 离线验证

在安装好 Python 依赖的环境下运行下列命令。浏览器测试还需要 Node.js、`playwright-core` 和 Chromium，可用环境变量 `CHROME_PATH` 指定浏览器可执行文件。

```sh
python -B -m unittest discover -s tests -p "test_*.py"
node tests/start_handoff.cjs
node tests/start_feedback.cjs
node tests/start_confirmation.cjs
node tests/teleop_controls.cjs
```

本次导出通过 130 项 Python 测试和 4 组前端离线测试。测试不向真机发送运动指令。[SHA-256 清单](sha256.txt) 覆盖提交中除清单自身外的文件，在支持 `sha256sum` 的终端可运行 `sha256sum -c sha256.txt` 校验初始快照。
