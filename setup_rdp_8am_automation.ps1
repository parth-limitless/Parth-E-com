<#
  Spice Nest Hub - 1-Click RDP 24x7 Server + Daily 8:00 AM Automation Setup
  Run this script as Administrator on your Windows RDP Server:
    powershell -ExecutionPolicy Bypass -File .\setup_rdp_8am_automation.ps1
#>

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $RepoRoot "spice-nest-hub\venv\Scripts\python.exe"
$AppPy = Join-Path $RepoRoot "app.py"
$DailyBat = Join-Path $RepoRoot "run_daily_8am.bat"

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Spice Nest Hub - RDP 24x7 & Daily 8:00 AM Setup" -ForegroundColor Yellow
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Open Windows Firewall for TCP Port 5000
Write-Host "`n[1/3] Allowing TCP Port 5000 in Windows Firewall..." -ForegroundColor Green
if (-not (Get-NetFirewallRule -DisplayName "SpiceNest Hub Port 5000" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "SpiceNest Hub Port 5000" -Direction Inbound -Protocol TCP -LocalPort 5000 -Action Allow | Out-Null
}
Write-Host "  OK: Port 5000 inbound rule active."

# 2. Register 24x7 Flask Server Startup Task
Write-Host "`n[2/3] Registering 24x7 Startup Task (SpiceNest_Server_24x7)..." -ForegroundColor Green
$srvAction = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$AppPy`"" -WorkingDirectory $RepoRoot
$srvTrigger = New-ScheduledTaskTrigger -AtStartup
$srvSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "SpiceNest_Server_24x7" -Action $srvAction -Trigger $srvTrigger -Settings $srvSettings -Force | Out-Null
Write-Host "  OK: SpiceNest_Server_24x7 registered."

# 3. Register Daily 8:00 AM Automation Task
Write-Host "`n[3/3] Registering Daily 8:00 AM Scraper Task (SpiceNest_Daily_8AM_Bot)..." -ForegroundColor Green
$botAction = New-ScheduledTaskAction -Execute $DailyBat -WorkingDirectory $RepoRoot
$botTrigger = New-ScheduledTaskTrigger -Daily -At 8:00AM
$botSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName "SpiceNest_Daily_8AM_Bot" -Action $botAction -Trigger $botTrigger -Settings $botSettings -Force | Out-Null
Write-Host "  OK: SpiceNest_Daily_8AM_Bot registered for 08:00 AM daily."

Write-Host "`nAll done! Your RDP server will run Spice Nest Hub 24x7 and auto-scrape every day at 8:00 AM." -ForegroundColor Cyan
