@echo off
cd /d "%~dp0"
echo Starting Spice Nest Daily 8AM Automation Runner...
".\spice-nest-hub\venv\Scripts\python.exe" ".\spice-nest-hub\daily_console_runner.py" --platform all
