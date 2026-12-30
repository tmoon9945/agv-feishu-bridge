$TaskName = "AgyFeishuBridge"
$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogFile = Join-Path $BridgeDir "bridge.log"

$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) {
    Write-Host "计划任务 [$TaskName]: $($task.State)" -ForegroundColor Cyan
} else {
    Write-Host "计划任务 [$TaskName]: 未安装" -ForegroundColor Yellow
}

$procs = Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -like "*agy-feishu-bridge*bridge.py*"
}
if ($procs) {
    foreach ($p in $procs) {
        Write-Host "后台进程: PID=$($p.ProcessId) Name=$($p.Name)" -ForegroundColor Green
    }
} else {
    Write-Host "后台进程: 未运行" -ForegroundColor Red
}

if (Test-Path $LogFile) {
    Write-Host "`n--- 最近 20 行日志 ($LogFile) ---" -ForegroundColor Gray
    Get-Content $LogFile -Tail 20 -Encoding UTF8
} else {
    Write-Host "日志文件尚未生成: $LogFile" -ForegroundColor Gray
}
