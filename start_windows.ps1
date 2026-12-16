# Windows 本地启动脚本（对应 Jetson 上的 start_jetson.sh）
# 直连机器狗可做真机联调。普通启动保持 20% 的导航电量门槛。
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
    Write-Host "巡检系统已在运行（PID $ownerId），无需重复启动。请直接访问 $appUrl/" -ForegroundColor Green
    # 虚拟环境可能在实际 Python 进程和启动脚本之间增加一层启动器。
    $parent = $owner
    foreach ($level in 1..2) {
        $previous = $parent
        $parent = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$($previous.ParentProcessId)" -ErrorAction SilentlyContinue
        if (!$parent -or $parent.CreationDate -gt $previous.CreationDate) { break }
        if ($parent.Name -in @('pwsh.exe','powershell.exe') -and
            $parent.CommandLine -match '(?i)-File\s+.*start_windows\.ps1"?\s+-NavigationBatteryTest(?:\s|$)') {
            Write-Warning "当前后台服务仍使用 8% 导航电量联调门槛。重复运行脚本不会切换到普通模式。"
            return
        }
    }
    Write-Host "保留已运行服务的启动参数，没有切换电量模式。"
    return
}

$env:PYTHONUTF8 = "1"
$env:PYTHONUNBUFFERED = "1"
$env:MYAPP_LOCAL_AUTH = "0"
$env:MYAPP_PUBLIC_MODE = "0"
$env:MYAPP_NAV_BATTERY_TEST = if ($NavigationBatteryTest) { "1" } else { "0" }
$env:MYAPP_BACKEND_URL = $appUrl
$env:MYAPP_WATER_DEVICE = "cpu"
$env:MYAPP_WATER_PRELOAD = "0"
$env:MYAPP_ACCESS_DB = "$ROOT\logs\access.sqlite3"
$env:OMP_NUM_THREADS = "2"
$env:MKL_NUM_THREADS = "2"

New-Item -ItemType Directory -Force -Path "$ROOT\logs", "$ROOT\outputs" | Out-Null

& "$ROOT\.venv-win\Scripts\python.exe" -u "$ROOT\backend\main.py"




