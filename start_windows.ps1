# Windows 本地启动脚本（对应 Jetson 上的 start_jetson.sh）
# Windows 地图导航最低电量为 10%。旧开关仅用于兼容已有启动命令。
param([switch]$NavigationBatteryTest)
$ErrorActionPreference = "Stop"
$ROOT = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ROOT

# 先检查端口，避免第二个进程在绑定端口前初始化现场设备。
$appUrl = "http://127.0.0.1:8000"
$listener = netstat.exe -ano -p TCP |
    Select-String '^\s*TCP\s+(?:127\.0\.0\.1|0\.0\.0\.0):8000\s+0\.0\.0\.0:0\s+\S+\s+(\d+)\s*$' |
    Select-Object -First 1
if ($listener) {
    $ownerId = [int]$listener.Matches[0].Groups[1].Value
    $owner = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$ownerId" -ErrorAction SilentlyContinue
    $entry = Join-Path $ROOT 'backend\main.py'
    if (!$owner -or $owner.Name -ne 'python.exe' -or
        !([string]$owner.CommandLine).TrimEnd('"').EndsWith($entry, [StringComparison]::OrdinalIgnoreCase)) {
        Write-Warning "端口 8000 已被其他程序占用或无法核实归属（PID $ownerId）。本次未启动，也未关闭任何进程。"
        return
    }
    try {
        $request = [System.Net.WebRequest]::Create("$appUrl/api/map/floors")
        $request.Proxy = $null
        $request.AllowAutoRedirect = $false
        $request.Timeout = 2500
        $response = $request.GetResponse()
        try {
            if ([int]$response.StatusCode -ne 200) { throw "HTTP $($response.StatusCode)" }
        } finally {
            $response.Close()
        }
    } catch {
        Write-Warning "本项目已占用 8000 端口（PID $ownerId），但地图接口尚未就绪。请稍后访问 $appUrl/，无需重复启动。"
        return
    }
    $navFiles = @($entry, "$ROOT\backend\x30_navigation_guard.py", "$ROOT\backend\x30_safety_feedback.py",
                  "$ROOT\backend\map_clearance.py", "$ROOT\backend\x30_nav_client.py", "$ROOT\backend\obstacle_stream.py",
                  "$ROOT\backend\route_control.py", "$ROOT\backend\access_control.py")
    $changedFiles = Get-Item -LiteralPath $navFiles -ErrorAction SilentlyContinue |
        Where-Object { $owner.CreationDate -and $_.LastWriteTime -gt $owner.CreationDate }
    if ($changedFiles) {
        Write-Warning "后台进程（PID $ownerId）尚未加载这些文件的最新修改（$($changedFiles.Name -join '、')）。重复运行启动脚本不会加载更新。"
        Write-Warning "当前终端没有启动新服务。在 PS 提示符下按 Ctrl+C 无法停止占用 8000 端口的旧后台。"
        Write-Host "旧后台启动于 $($owner.CreationDate.ToString('yyyy-MM-dd HH:mm:ss'))，程序为 $entry"
        Write-Host "先确认没有任务且机器狗已停稳。只有仍在运行旧服务的原终端能用 Ctrl+C 正常退出。隐藏启动时可能没有可见窗口。"
        Write-Host "旧后台正常退出、8000 端口释放后，再运行 .\start_windows.ps1。"
    } else {
        Write-Host "巡检系统已在运行（PID $ownerId），无需重复启动。请直接访问 $appUrl/" -ForegroundColor Green
    }
    return
}

$env:PYTHONUTF8 = "1"
$env:PYTHONUNBUFFERED = "1"
$env:MYAPP_LOCAL_AUTH = "0"
$env:MYAPP_PUBLIC_MODE = "0"
if ($NavigationBatteryTest) {
    Write-Host "Windows 地图导航最低电量已统一为 10%，无需额外的联调参数。"
}
$env:MYAPP_BACKEND_URL = $appUrl
$env:MYAPP_WATER_DEVICE = "cpu"
$env:MYAPP_WATER_PRELOAD = "0"
$env:MYAPP_ACCESS_DB = "$ROOT\logs\access.sqlite3"
$env:OMP_NUM_THREADS = "2"
$env:MKL_NUM_THREADS = "2"

New-Item -ItemType Directory -Force -Path "$ROOT\logs", "$ROOT\outputs" | Out-Null

& "$ROOT\.venv-win\Scripts\python.exe" -u "$ROOT\backend\main.py"




