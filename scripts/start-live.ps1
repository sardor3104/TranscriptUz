# Starts the full live stack (Postgres + Redis + local Bot API + bot) in Docker.
# Run from anywhere:  powershell -ExecutionPolicy Bypass -File .\scripts\start-live.ps1

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $projectRoot

$dockerBin = "C:\Program Files\Docker\Docker\resources\bin"
$docker = Join-Path $dockerBin "docker.exe"
if (-not (Test-Path $docker)) {
    $docker = "docker"
} else {
    $env:Path = "$dockerBin;$env:Path"
}

Write-Host "[1/5] Starting Docker Desktop..." -ForegroundColor Cyan
$desktop = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
if ((Test-Path $desktop) -and -not (Get-Process "Docker Desktop" -ErrorAction SilentlyContinue)) {
    Start-Process $desktop | Out-Null
}

$engineReady = $false
for ($i = 0; $i -lt 90; $i++) {
    & $docker info *> $null
    if ($LASTEXITCODE -eq 0) {
        $engineReady = $true
        break
    }
    Start-Sleep -Seconds 4
}
if (-not $engineReady) {
    Write-Host "Docker engine did not start." -ForegroundColor Red
    Write-Host "Open Docker Desktop once, accept its terms, and run this script again."
    exit 1
}
Write-Host "Docker engine is ready." -ForegroundColor Green

Write-Host "[2/5] Stopping the old host bot (port 8080)..." -ForegroundColor Cyan
$hostBots = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object { $_.CommandLine -match "app\.main" }
foreach ($proc in $hostBots) {
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
}
$listener = Get-NetTCPConnection -State Listen -LocalPort 8080 -ErrorAction SilentlyContinue
foreach ($conn in $listener) {
    Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2

Write-Host "[3/5] Building and starting containers..." -ForegroundColor Cyan
# docker writes pull/build progress to stderr; keep PowerShell from treating it as a
# terminating error when the caller redirects output.
$previousPreference = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $docker compose --profile local-api up -d --build
$composeExit = $LASTEXITCODE
$ErrorActionPreference = $previousPreference
if ($composeExit -ne 0) {
    Write-Host "docker compose failed (exit $composeExit)." -ForegroundColor Red
    exit 1
}

Write-Host "[4/5] Waiting for the bot API..." -ForegroundColor Cyan
$healthy = $false
for ($i = 0; $i -lt 90; $i++) {
    try {
        $response = Invoke-WebRequest -Uri "http://127.0.0.1:8080/readyz" -UseBasicParsing -TimeoutSec 3
        if ($response.StatusCode -eq 200) {
            $healthy = $true
            break
        }
    } catch {
        # still starting
    }
    Start-Sleep -Seconds 2
}

Write-Host "[5/5] Status" -ForegroundColor Cyan
$previousPreference = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $docker compose ps
$ErrorActionPreference = $previousPreference
Write-Host ""
if ($healthy) {
    Write-Host "Bot is live: http://127.0.0.1:8080/readyz" -ForegroundColor Green
    Write-Host "Open @TranscriptUzbot in Telegram and send a file."
    $token = (Select-String -Path .env -Pattern "^ADMIN_API_TOKEN=").Line -replace "^ADMIN_API_TOKEN=", ""
    if ($token) {
        try {
            $stats = Invoke-RestMethod -Uri "http://127.0.0.1:8080/admin/stats" -Headers @{ "X-Admin-Token" = $token } -TimeoutSec 5
            $stats | ConvertTo-Json -Depth 5
        } catch {
            Write-Host "Admin stats are not available yet."
        }
    }
} else {
    Write-Host "The bot is not ready. Recent logs:" -ForegroundColor Yellow
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $docker compose logs --tail 60 bot
    $ErrorActionPreference = $previousPreference
    exit 1
}

exit 0
