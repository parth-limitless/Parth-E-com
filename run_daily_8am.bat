@echo off
cd /d "%~dp0"
set SPICENEST_HUB_URL=https://parth-e-com.onrender.com
echo Starting Spice Nest Daily 8AM Automation Runner (Syncing to %SPICENEST_HUB_URL%)...
".\spice-nest-hub\venv\Scripts\python.exe" ".\spice-nest-hub\daily_console_runner.py" --platform all
