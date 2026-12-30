param(
    [string]$WorkDir = ""
)

$ErrorActionPreference = "Stop"
$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$EnvFile = Join-Path $BridgeDir ".env"

if (-not (Test-Path $EnvFile)) {
    Write-Host "未找到 $EnvFile" -ForegroundColor Yellow
    Write-Host "请先复制 .env.example 为 .env 并填入 LARK_APP_ID 与 LARK_APP_SECRET：" -ForegroundColor Cyan
    Write-Host "  Copy-Item `"$BridgeDir\.env.example`" `"$EnvFile`""
    exit 1
}

$ArgsList = @((Join-Path $BridgeDir "bridge.py"), "--env-file", $EnvFile)
if ($WorkDir -ne "") {
    $ArgsList += @("--work-dir", $WorkDir)
}

python @ArgsList
