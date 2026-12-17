# Read only local Ethernet state. Runs on Windows PowerShell 5.1 or PowerShell 7.
param(
    [string]$AdapterName = '以太网',
    [ValidateRange(2, 600)][int]$Seconds = 45
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dir = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $dir -Force | Out-Null
$log = Join-Path $dir ("ethernet-{0}-{1}.txt" -f (Get-Date -Format 'yyyyMMdd-HHmmss'),$PID)
function Write-LinkEvent([string]$Message) {
    $line = '{0}  {1}' -f (Get-Date -Format 'HH:mm:ss.fff'),$Message
    Write-Host $line
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}
function Find-EthernetInterface {
    [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() |
        Where-Object { $_.Name -eq $AdapterName } | Select-Object -First 1
}
$card = Find-EthernetInterface
if (!$card) { throw "找不到网卡 $AdapterName，请检查网卡名称。" }
$id = $card.Id
Write-LinkEvent "正在检查 $AdapterName，时长 $Seconds 秒。只读电脑网卡，不下发指令。请保持设备静止。"
Write-LinkEvent $card.Description
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$prior = ''
$lastStats = $null
$breaks = 0
$failed = 0
$tx = 0
$rx = 0
$readings = 0
$rates = @()
$since = $null
$longest = 0
while ($timer.Elapsed.TotalSeconds -lt $Seconds) {
    $card = Find-EthernetInterface
    if ($card -and $card.Id -ne $id) { throw '网卡已更换，请重新开始检查。' }
    $up = $card -and $card.OperationalStatus -eq 'Up'
    if ($up) {
        $mbps = [math]::Round($card.Speed / 1e6)
        if ($rates -notcontains $mbps) { $rates += $mbps }
        $state = "已连接，协商速率 $mbps Mbps"
        if ($null -ne $since) {
            $span = $timer.Elapsed.TotalSeconds - $since
            $longest = [math]::Max([double]$longest, [double]$span)
            Write-LinkEvent ('恢复连接，观测到断开约 {0:F1} 秒' -f $span)
            $since = $null
        }
        try {
            $stats = $card.GetIPv4Statistics()
            if ($null -ne $lastStats) {
                $tx += [math]::Max([long]0, [long]($stats.OutgoingPacketsWithErrors - $lastStats.OutgoingPacketsWithErrors))
                $rx += [math]::Max([long]0, [long]($stats.IncomingPacketsWithErrors - $lastStats.IncomingPacketsWithErrors))
            }
            $lastStats = $stats
        } catch { $failed++ }
    } else {
        $state = '未连接'
        if ($null -eq $since) {
            $since = $timer.Elapsed.TotalSeconds
            $breaks++
        }
    }
    if ($state -ne $prior) { Write-LinkEvent $state; $prior = $state }
    $readings++
    Start-Sleep -Milliseconds 300
}
if ($null -ne $since) { $longest = [math]::Max([double]$longest, [double]($timer.Elapsed.TotalSeconds - $since)) }
Write-LinkEvent ('采样 {0} 次，断开 {1} 段，最长约 {2:F1} 秒，新增发送错误 {3}、接收错误 {4}，统计读取失败 {5} 次。' -f $readings,$breaks,$longest,$tx,$rx,$failed)
if ($breaks -or $tx -or $rx -or $rates.Count -gt 1) {
    Write-LinkEvent '观察到链路异常。确认停机并防止误动后，先换已知正常的网线，再单独排查接口和交换机。'
} elseif ($failed) {
    Write-LinkEvent '统计信息不完整，请复查。'
} else {
    Write-LinkEvent '本次采样未观察到断开或新增错误。此结果只反映网卡，不代表机器人或导航状态。'
}
Write-Host "记录已保存到 $log"
