@echo off
chcp 65001 >nul
cd /d "%~dp0"
"..\.venv\Scripts\python.exe" -X utf8 -m tianjin_sim.server --host 127.0.0.1 --port 8765 --open
pause
