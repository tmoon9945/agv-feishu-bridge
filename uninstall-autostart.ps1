$ErrorActionPreference = "Stop"

$TaskName = "AgyFeishuBridge"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已卸载开机自启任务: $TaskName" -ForegroundColor Yellow
} else {
    Write-Host "未找到已注册的任务: $TaskName" -ForegroundColor Gray
}

Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -like "*agy-feishu-bridge*bridge.py*"
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "已停止后台进程: PID=$($_.ProcessId)" -ForegroundColor Yellow
}
