$ErrorActionPreference = "Stop"

$TaskName = "AgyFeishuBridge"
$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BridgeScript = Join-Path $BridgeDir "bridge.py"
$EnvFile = Join-Path $BridgeDir ".env"

if (-not (Test-Path $EnvFile)) {
    Write-Error "未找到 $EnvFile，请先配置 LARK_APP_ID 与 LARK_APP_SECRET。"
    exit 1
}

$Pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $Pythonw) {
    $Pythonw = "D:\setup\python\pythonw.exe"
}
if (-not (Test-Path $Pythonw)) {
    Write-Error "未找到 pythonw.exe，请确认 Python 已正确安装。"
    exit 1
}

# 清理已有同脚本进程，避免重复连接
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -like "*agy-feishu-bridge*bridge.py*"
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

$Action = New-ScheduledTaskAction `
    -Execute $Pythonw `
    -Argument "`"$BridgeScript`" --env-file `"$EnvFile`"" `
    -WorkingDirectory $BridgeDir

$CurrentUser = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$Principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description "飞书 ↔ Antigravity CLI (agy) 免 GEMINI_API_KEY 后台双向桥接服务" `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3

$task = Get-ScheduledTask -TaskName $TaskName
$proc = Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -like "*agy-feishu-bridge*bridge.py*"
} | Select-Object -First 1

Write-Host "任务状态: $($task.State)" -ForegroundColor Green
if ($proc) {
    Write-Host "后台进程已启动: PID=$($proc.ProcessId) ($($proc.Name))" -ForegroundColor Green
} else {
    Write-Warning "暂未检测到运行中的 bridge.py 进程，请检查 D:\tools\agy-feishu-bridge\bridge.log"
}
